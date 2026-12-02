"""Search: keyword (FTS5 trigram + bm25), similarity (vector backend) and hybrid (reciprocal rank fusion)."""
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .config import SEARCH_MODES, Settings
from .db import Database
from .vectorstore import TRUST_ORDER, chunk_filter_sql

RRF_K = 60
MIN_SIMILARITY = 0.1
CANDIDATES = 50


def rrf(rank_lists: Sequence[Sequence[int]], k: int = RRF_K) -> List[Tuple[int, float]]:
    """Reciprocal rank fusion over ranked id lists; returns [(id, score)] best first (stable on ties)."""
    scores: Dict[int, float] = {}
    first_seen: Dict[int, int] = {}
    for lst in rank_lists:
        for rank, cid in enumerate(lst, 1):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
            first_seen.setdefault(cid, len(first_seen))
    return sorted(scores.items(), key=lambda kv: (-kv[1], first_seen[kv[0]]))


class SearchService:
    def __init__(self, db: Database, settings: Settings, embedding, vector):
        self.db, self.settings, self.embedding, self.vector = db, settings, embedding, vector

    # ------------------------------------------------------------------ candidate lists
    def _keyword(self, query: str, filters: dict, limit: int) -> List[Tuple[int, float]]:
        terms = list(dict.fromkeys(re.findall(r"\w+", query, re.UNICODE)))[:12]
        long_terms = [t for t in terms if len(t) >= 3]
        where, params = chunk_filter_sql(filters)
        if long_terms:
            match = " OR ".join('"%s"' % t.replace('"', '""') for t in long_terms)
            rows = self.db.query(
                "SELECT c.id AS id, bm25(chunks_fts) AS score FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
                "WHERE chunks_fts MATCH ? AND " + where + " ORDER BY score LIMIT ?", [match] + params + [limit])
            return [(r["id"], -float(r["score"])) for r in rows]
        if not terms:
            return []
        like_parts, like_params = [], []
        for t in terms:
            esc = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_parts.append("(length(c.text) - length(replace(lower(c.text), lower(?), ''))) / %d" % max(1, len(t)))
            like_params.append(t)
        hit = " OR ".join("c.text LIKE ? ESCAPE '\\'" for _ in terms)
        hit_params = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for t in terms]
        rows = self.db.query(
            "SELECT c.id AS id, (%s) AS score FROM chunks c WHERE (%s) AND %s ORDER BY score DESC, c.id LIMIT ?"
            % (" + ".join(like_parts), hit, where), like_params + hit_params + params + [limit])
        return [(r["id"], float(r["score"])) for r in rows]

    def _similar(self, query: str, filters: dict, limit: int) -> List[Tuple[int, float]]:
        hits = self.vector.query(self.embedding.embed(query), limit, filters)
        return [(cid, sim) for cid, sim in hits if sim >= MIN_SIMILARITY]

    # ------------------------------------------------------------------ public API
    def search(self, query: str, mode: Optional[str] = None, top_k: int = 5, collection: Optional[str] = None,
               source_ids: Optional[Sequence[str]] = None, min_trust: Optional[str] = None,
               verification: Optional[Sequence[str]] = None, exclude_failed: bool = False) -> dict:
        if not query or not query.strip():
            raise ValueError("query must not be empty")
        mode = mode or self.settings.default_search_mode
        if mode not in SEARCH_MODES:
            raise ValueError("mode must be one of %s" % ", ".join(SEARCH_MODES))
        if not isinstance(top_k, int) or not (1 <= top_k <= 100):
            raise ValueError("top_k must be between 1 and 100")
        filters = {"collection": collection, "source_ids": list(source_ids or []), "verification": list(verification or []),
                   "exclude_failed": exclude_failed}
        if min_trust:
            if min_trust not in TRUST_ORDER:
                raise ValueError("min_trust must be one of %s" % ", ".join(TRUST_ORDER))
            filters["trust_levels"] = TRUST_ORDER[: TRUST_ORDER.index(min_trust) + 1]

        with self.db.read_lock():
            return self._rank(query, mode, top_k, filters)

    def _rank(self, query, mode, top_k, filters):
        kw = self._keyword(query, filters, CANDIDATES) if mode in ("keyword", "hybrid") else []
        sim = self._similar(query, filters, CANDIDATES) if mode in ("similarity", "hybrid") else []
        kw_rank = {cid: i for i, (cid, _) in enumerate(kw, 1)}
        sim_rank = {cid: i for i, (cid, _) in enumerate(sim, 1)}
        kw_score, sim_score = dict(kw), dict(sim)

        if mode == "keyword":
            ordered = [(cid, kw_score[cid]) for cid, _ in kw]
        elif mode == "similarity":
            ordered = [(cid, sim_score[cid]) for cid, _ in sim]
        else:
            ordered = rrf([[c for c, _ in kw], [c for c, _ in sim]])
        ordered = ordered[:top_k]

        rows = {}
        if ordered:
            marks = ",".join("?" * len(ordered))
            for r in self.db.query(
                    "SELECT c.*, s.name AS source_name FROM chunks c LEFT JOIN sources s ON s.id = c.source_id "
                    "WHERE c.id IN (%s)" % marks, [cid for cid, _ in ordered]):
                rows[r["id"]] = r
        results = []
        for cid, score in ordered:
            r = rows.get(cid)
            if r is None:
                continue
            scores = {}
            if mode == "keyword":
                scores = {"keyword": score, "keyword_rank": kw_rank.get(cid)}
            elif mode == "similarity":
                scores = {"similarity": score, "similarity_rank": sim_rank.get(cid)}
            else:
                scores = {"rrf": score, "keyword_rank": kw_rank.get(cid), "similarity_rank": sim_rank.get(cid),
                          "similarity": sim_score.get(cid)}
            results.append({
                "chunk_id": cid, "score": score, "scores": scores, "text": r["text"],
                "citation": {"source_id": r["source_id"], "source_name": r["source_name"], "document_id": r["document_id"],
                             "chunk_id": cid, "title": r["title"], "location": r["original_location"],
                             "page_section": r["page_section"], "collected_at": r["collected_at"],
                             "modified_at": r["modified_at"], "content_hash": r["content_hash"],
                             "trust_level": r["trust_level"], "verification_status": r["verification_status"]}})
        return {"query": query, "mode": mode, "top_k": top_k, "count": len(results), "results": results}
