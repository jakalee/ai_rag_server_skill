"""Slice 5: indexing pipeline (discover -> fetch -> parse -> normalize -> provenance -> hash/dedupe -> chunk -> index)
and search (keyword / similarity / hybrid) with citations."""
import hashlib
import io
import json
import zipfile

import httpx
import pytest

from local_rag_hub.config import Settings
from local_rag_hub.connectors.base import Context
from local_rag_hub.credentials import CredentialStore, InMemoryBackend
from local_rag_hub.db import Database
from local_rag_hub.embeddings import HashEmbedding
from local_rag_hub.pipeline import IndexPipeline, NullHooks
from local_rag_hub.search import SearchService, rrf
from local_rag_hub.sources import SourceRepo
from local_rag_hub.vectorstore import SqliteVectorBackend


class Hooks(NullHooks):
    def __init__(self, cancel_after=None):
        self.events, self.failures, self.cancel_after, self._n = [], [], cancel_after, 0

    def emit(self, level, stage, message, location=None, data=None):
        self.events.append((level, stage, message, location))
        if stage == "index" and location:
            self._n += 1

    def record_failure(self, location, error):
        self.failures.append((location, error))

    def is_cancelled(self):
        return self.cancel_after is not None and self._n >= self.cancel_after


class RecordingVector(SqliteVectorBackend):
    def __init__(self, db):
        super().__init__(db)
        self.upserts, self.deletes = [], []

    def upsert_many(self, items):
        self.upserts += [i[0] for i in items]
        super().upsert_many(items)

    def delete(self, chunk_ids):
        self.deletes += list(chunk_ids)
        super().delete(chunk_ids)


@pytest.fixture
def hub(tmp_path):
    db = Database(tmp_path / "hub.sqlite3")
    settings = Settings(data_dir=tmp_path / "data", allowed_roots=[tmp_path / "files"])
    (tmp_path / "files").mkdir()
    creds = CredentialStore(InMemoryBackend())
    repo = SourceRepo(db, settings, creds)
    ctx = Context(settings=settings, credentials=creds, resolve_hosts=False, sleep=lambda s: None)
    emb = HashEmbedding()
    vec = RecordingVector(db)
    pipe = IndexPipeline(db, settings, ctx, emb, vec)
    search = SearchService(db, settings, emb, vec)

    class H:
        pass
    h = H()
    h.db, h.settings, h.repo, h.ctx, h.pipe, h.search, h.vec, h.root, h.creds = db, settings, repo, ctx, pipe, search, vec, tmp_path / "files", creds
    yield h
    db.close()


def add_source(h, name="docs", sub="docs", **kw):
    d = h.root / sub
    d.mkdir(parents=True, exist_ok=True)
    cfg = {"name": name, "type": "local_folder", "endpoint": str(d)}
    cfg.update(kw)
    return h.repo.create(cfg), d


def write(d, name, text):
    (d / name).write_text(text, encoding="utf-8")


def count(h, table, where="1=1", params=()):
    return h.db.query_one("SELECT count(*) c FROM %s WHERE %s" % (table, where), params)["c"]


# ====================================================================== pipeline
def test_index_new_documents_with_full_chunk_metadata(hub):
    s, d = add_source(hub, provenance={"trust_level": "approved", "verification_policy": "internal"})
    write(d, "guide.md", "# Winding Guide\nHow to design a motor winding.\n\n## Slots\nTwelve slots and eight poles.")
    write(d, "notes.txt", "plain note about stator teeth")
    stats = hub.pipe.index_source(s, Hooks())
    assert stats["discovered"] == 2 and stats["new"] == 2 and stats["failed"] == 0 and stats["chunks"] >= 3
    assert stats["status"] == "succeeded"
    rows = hub.db.query("SELECT * FROM chunks")
    assert rows
    for r in rows:
        assert r["source_id"] == s["id"] and r["original_location"] and r["title"]
        assert r["collected_at"] and r["modified_at"] and len(r["content_hash"]) == 64
        assert r["trust_level"] == "approved" and r["verification_status"] == "verified"
        assert r["embedding"] is not None
    sections = {r["page_section"] for r in rows}
    assert "Slots" in sections
    assert count(hub, "chunks_fts") == count(hub, "chunks")


def test_incremental_unchanged_updated_and_deleted(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "alpha original content here")
    write(d, "b.txt", "beta stays the same")
    hub.pipe.index_source(s, Hooks())
    again = hub.pipe.index_source(s, Hooks())
    assert again["unchanged"] == 2 and again["new"] == 0 and again["chunks"] == 0
    write(d, "a.txt", "alpha completely rewritten text")
    third = hub.pipe.index_source(s, Hooks())
    assert third["updated"] == 1 and third["unchanged"] == 1
    hits = hub.search.search("rewritten", mode="keyword")["results"]
    assert hits and hits[0]["citation"]["title"] == "a.txt"
    assert not hub.search.search("original", mode="keyword")["results"]
    (d / "b.txt").unlink()
    fourth = hub.pipe.index_source(s, Hooks())
    assert fourth["deleted_candidate"] == 1 and fourth["deleted"] == 0
    assert count(hub, "chunks", "source_id=?", (s["id"],)) == count(hub, "chunks_fts")
    assert hub.search.search("stays", mode="keyword")["results"]


def test_deletion_policy_keep(hub):
    s, d = add_source(hub, provenance={"deletion_policy": "keep"})
    write(d, "a.txt", "alpha content")
    write(d, "b.txt", "beta content")
    hub.pipe.index_source(s, Hooks())
    (d / "b.txt").unlink()
    stats = hub.pipe.index_source(s, Hooks())
    assert stats["deleted"] == 0
    assert hub.search.search("beta", mode="keyword")["results"]


def test_empty_discovery_never_wipes_index(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "alpha content")
    hub.pipe.index_source(s, Hooks())
    (d / "a.txt").unlink()
    h = Hooks()
    stats = hub.pipe.index_source(s, h)
    assert stats["deleted"] == 0 and count(hub, "chunks") > 0
    assert any(lvl == "warning" and "deletion" in msg.lower() for lvl, _, msg, _ in h.events)


def test_same_source_duplicates_are_not_indexed_twice(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "identical body text for dedupe")
    write(d, "copy.txt", "identical body text for dedupe")
    stats = hub.pipe.index_source(s, Hooks())
    assert stats["new"] == 1 and stats["duplicates"] == 1
    assert count(hub, "documents", "status='duplicate'") == 1
    assert count(hub, "chunks") == 1


def test_cross_source_copy_is_flagged_and_corroborates(hub):
    s1, d1 = add_source(hub, "one", "one", provenance={"verification_policy": "corroborated"})
    s2, d2 = add_source(hub, "two", "two", provenance={"verification_policy": "corroborated"})
    write(d1, "x.txt", "same knowledge in two places")
    write(d2, "y.txt", "same knowledge in two places")
    hub.pipe.index_source(s1, Hooks())
    hub.pipe.index_source(s2, Hooks())
    meta = json.loads(hub.db.query_one("SELECT meta FROM documents WHERE source_id=?", (s2["id"],))["meta"])
    assert meta["verification"]["checks"]["duplicate"] is True
    assert meta["verification"]["checks"]["corroborating_sources"] == 1
    assert count(hub, "chunks", "source_id=?", (s2["id"],)) == 1               # cross-source copies stay searchable


def test_blocked_source_indexes_nothing(hub):
    s, d = add_source(hub, provenance={"trust_level": "blocked"})
    write(d, "a.txt", "should not be indexed")
    stats = hub.pipe.index_source(s, Hooks())
    assert stats["excluded"] == 1 and stats["chunks"] == 0 and count(hub, "chunks") == 0


def test_strict_failed_verification_is_excluded_when_enabled(hub):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html><title>T</title><body>page text here</body></html>")
    ctx = Context(settings=hub.settings, credentials=hub.creds, resolve_hosts=False, sleep=lambda s: None,
                  http_factory=lambda verify=True, timeout=30: httpx.Client(transport=httpx.MockTransport(handler)))
    pipe = IndexPipeline(hub.db, hub.settings, ctx, HashEmbedding(), hub.vec)
    s = hub.repo.create({"name": "web", "type": "public_web", "endpoint": "http://docs.example.com/",
                         "file_types": ["html"], "config": {"max_depth": 0, "rate_limit_per_sec": 0},
                         "provenance": {"verification_policy": "strict", "exclude_failed": True}})
    stats = pipe.index_source(s, Hooks())
    assert stats["excluded"] == 1 and count(hub, "chunks") == 0
    keep = hub.repo.update(s["id"], {"provenance": {"exclude_failed": False}})
    stats2 = pipe.index_source(keep, Hooks())
    assert stats2["new"] == 1
    assert hub.db.query_one("SELECT verification_status FROM chunks")["verification_status"] == "failed"


def test_failed_documents_are_reported_not_hidden(hub, monkeypatch):
    s, d = add_source(hub, file_types=["txt", "docx", "pdf"])
    write(d, "good.txt", "good document text")
    (d / "broken.docx").write_bytes(b"not a zip at all")
    (d / "x.pdf").write_bytes(b"%PDF-1.4")
    from local_rag_hub import parsers
    monkeypatch.setattr(parsers, "_have_module", lambda name: False)
    h = Hooks()
    stats = hub.pipe.index_source(s, h)
    assert stats["new"] == 1 and stats["failed"] == 2 and stats["status"] == "partial"
    errs = dict(h.failures)
    assert any("broken.docx" in k for k in errs) and any("pypdf" in v for k, v in errs.items() if k.endswith("x.pdf"))
    assert hub.search.search("good", mode="keyword")["results"]


def test_all_documents_failing_marks_job_failed(hub):
    s, d = add_source(hub, file_types=["docx"])
    (d / "a.docx").write_bytes(b"junk")
    assert hub.pipe.index_source(s, Hooks())["status"] == "failed"


def test_discovery_error_sets_failed_without_deleting(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "alpha")
    hub.pipe.index_source(s, Hooks())
    bad = dict(s, endpoint=str(hub.root.parent / "outside"))       # outside the allowed root -> discovery error
    stats = hub.pipe.index_source(bad, Hooks())
    assert stats["status"] == "failed" and "allowed" in stats["error"].lower()
    assert count(hub, "chunks") > 0


def test_cancellation_stops_and_skips_deletion(hub):
    s, d = add_source(hub)
    for i in range(5):
        write(d, "f%d.txt" % i, "document number %d" % i)
    stats = hub.pipe.index_source(s, Hooks(cancel_after=2))
    assert stats["status"] == "cancelled" and stats["new"] < 5 and stats["deleted"] == 0


def test_stage_events_in_order(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "alpha text for stages")
    h = Hooks()
    hub.pipe.index_source(s, h)
    stages = [st for _, st, _, loc in h.events if loc]
    for expected in ("fetch", "parse", "normalize", "provenance", "hash", "chunk", "index"):
        assert expected in stages
    assert stages.index("fetch") < stages.index("parse") < stages.index("chunk") < stages.index("index")
    assert "discover" in [st for _, st, _, _ in h.events]


def test_vector_backend_receives_upserts_and_deletes(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "alpha version one")
    hub.pipe.index_source(s, Hooks())
    first = list(hub.vec.upserts)
    assert first
    write(d, "a.txt", "alpha version two changed")
    hub.pipe.index_source(s, Hooks())
    assert set(first) <= set(hub.vec.deletes)                 # old chunk vectors removed on update
    assert len(hub.vec.upserts) > len(first)


def test_retry_only_given_locations(hub):
    s, d = add_source(hub)
    write(d, "a.txt", "alpha text")
    write(d, "b.txt", "beta text")
    stats = hub.pipe.index_source(s, Hooks(), only_locations={str(d / "b.txt")})
    assert stats["new"] == 1 and stats["deleted"] == 0
    assert hub.search.search("beta", mode="keyword")["results"] and not hub.search.search("alpha", mode="keyword")["results"]


# ====================================================================== search
@pytest.fixture
def corpus(hub):
    s, d = add_source(hub, provenance={"trust_level": "official", "verification_policy": "internal"})
    write(d, "motor.md", "# Motor winding\nThe winding factor of a twelve slot eight pole machine is 0.866.\n\n"
                          "## Cooling\nWater jacket cooling removes copper loss heat.")
    write(d, "sales.txt", "Quarterly sales revenue grew by ten percent in the northern region.")
    write(d, "korean.md", "# 권선 설계\n집중권 권선 설계에서는 슬롯 수와 극수의 조합이 중요합니다.")
    hub.pipe.index_source(s, Hooks())
    return hub, s, d


def test_keyword_search_bm25_and_citation(corpus):
    hub, s, d = corpus
    out = hub.search.search("winding factor", mode="keyword", top_k=3)
    assert out["mode"] == "keyword" and out["results"]
    top = out["results"][0]
    c = top["citation"]
    assert c["title"] == "Motor winding" and c["source_id"] == s["id"] and c["source_name"] == "docs"
    assert c["location"].endswith("motor.md") and c["page_section"] == "Motor winding"
    assert c["trust_level"] == "official" and c["verification_status"] == "verified"
    assert c["content_hash"] and c["collected_at"] and c["modified_at"] and c["chunk_id"] == top["chunk_id"]
    assert "winding factor" in top["text"]


def test_keyword_korean_trigram_and_short_terms(corpus):
    hub, _, _ = corpus
    top = hub.search.search("집중권 권선", mode="keyword")["results"][0]["citation"]
    assert top["title"] == "권선 설계" and top["location"].endswith("korean.md")
    assert hub.search.search("권선", mode="keyword")["results"]                     # 2-char term uses the LIKE fallback
    assert hub.search.search("극수", mode="keyword")["results"]


def test_similarity_search_ranks_related_text_first(corpus):
    hub, _, _ = corpus
    out = hub.search.search("sales revenue growth region", mode="similarity", top_k=3)
    assert out["results"][0]["citation"]["title"] == "sales.txt"
    assert "similarity" in out["results"][0]["scores"]


def test_hybrid_is_default_and_uses_rrf(corpus):
    hub, _, _ = corpus
    out = hub.search.search("water cooling copper loss")
    assert out["mode"] == "hybrid"
    top = out["results"][0]
    assert top["citation"]["page_section"] == "Cooling"
    assert {"rrf", "keyword_rank", "similarity_rank"} <= set(top["scores"])


def test_rrf_function():
    fused = rrf([[10, 20, 30], [30, 20, 40]], k=60)
    order = [cid for cid, _ in fused]
    assert order[0] in (20, 30) and set(order) == {10, 20, 30, 40}
    assert dict(fused)[20] > dict(fused)[10]
    assert rrf([]) == []


def test_filters_by_collection_source_trust_and_verification(corpus):
    hub, s, d = corpus
    s2, d2 = add_source(hub, "other", "other", collection="misc", provenance={"trust_level": "reference"})
    write(d2, "misc.txt", "winding notes from a reference source")
    hub.pipe.index_source(s2, Hooks())
    assert {r["citation"]["source_name"] for r in hub.search.search("winding", mode="keyword", top_k=10)["results"]} == {"docs", "other"}
    only = hub.search.search("winding", mode="keyword", collection="misc")["results"]
    assert [r["citation"]["source_name"] for r in only] == ["other"]
    assert {r["citation"]["source_name"] for r in hub.search.search("winding", mode="keyword", source_ids=[s["id"]], top_k=10)["results"]} == {"docs"}
    trusted = hub.search.search("winding", mode="keyword", min_trust="approved", top_k=10)["results"]
    assert {r["citation"]["source_name"] for r in trusted} == {"docs"}
    ver = hub.search.search("winding", mode="keyword", verification=["verified"], top_k=10)["results"]
    assert {r["citation"]["source_name"] for r in ver} == {"docs"}


def test_excluded_and_failed_never_returned(hub):
    s, d = add_source(hub, provenance={"trust_level": "blocked"})
    write(d, "a.txt", "blocked winding text")
    hub.pipe.index_source(s, Hooks())
    assert hub.search.search("winding", mode="keyword")["results"] == []


def test_top_k_and_input_validation(corpus):
    hub, _, _ = corpus
    assert len(hub.search.search("the", mode="keyword", top_k=1)["results"]) <= 1
    with pytest.raises(ValueError):
        hub.search.search("   ")
    with pytest.raises(ValueError):
        hub.search.search("x", mode="magic")
    with pytest.raises(ValueError):
        hub.search.search("x", top_k=0)
    assert hub.search.search("zzzzqqqq nonexistent", mode="keyword")["results"] == []


def test_fts_special_characters_are_safe(corpus):
    hub, _, _ = corpus
    for q in ['winding" OR 1=1 --', "NEAR(a b)", "* AND (", "'; DROP TABLE chunks; --"]:
        hub.search.search(q, mode="keyword")
    assert count(hub, "chunks") > 0


def test_search_result_hashes_match_document_text(corpus):
    hub, _, d = corpus
    r = hub.search.search("sales revenue", mode="keyword")["results"][0]
    expected = hashlib.sha256((d / "sales.txt").read_text(encoding="utf-8").strip().encode("utf-8")).hexdigest()
    assert r["citation"]["content_hash"] == expected
