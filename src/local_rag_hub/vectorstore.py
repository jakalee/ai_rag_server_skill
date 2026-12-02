"""Vector backends: SQLite (default, brute force cosine, no extra dependency) and an optional Chroma adapter."""
import importlib.util
import math
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .db import Database
from .embeddings import from_bytes, to_bytes
from .errors import CapabilityError

TRUST_ORDER = ["official", "approved", "general", "reference"]


def chunk_filter_sql(filters: dict, alias: str = "c") -> Tuple[str, list]:
    """WHERE fragment shared by keyword and vector search. Blocked sources are never searchable."""
    clauses = ["%s.trust_level != 'blocked'" % alias]
    params: list = []
    if filters.get("collection"):
        clauses.append("%s.collection = ?" % alias)
        params.append(filters["collection"])
    if filters.get("source_ids"):
        clauses.append("%s.source_id IN (%s)" % (alias, ",".join("?" * len(filters["source_ids"]))))
        params += list(filters["source_ids"])
    if filters.get("trust_levels"):
        clauses.append("%s.trust_level IN (%s)" % (alias, ",".join("?" * len(filters["trust_levels"]))))
        params += list(filters["trust_levels"])
    if filters.get("verification"):
        clauses.append("%s.verification_status IN (%s)" % (alias, ",".join("?" * len(filters["verification"]))))
        params += list(filters["verification"])
    if filters.get("exclude_failed"):
        clauses.append("%s.verification_status != 'failed'" % alias)
    return " AND ".join(clauses), params


class SqliteVectorBackend:
    name = "sqlite"

    def __init__(self, db: Database):
        self.db = db

    def upsert_many(self, items: Sequence[Tuple[int, List[float], dict]]) -> None:
        self.db.executemany("UPDATE chunks SET embedding=? WHERE id=?", [(to_bytes(v), cid) for cid, v, _ in items])

    def delete(self, chunk_ids: Iterable[int]) -> None:
        return None                                   # embeddings live in the chunk rows, deleted with them

    def ready(self):
        self.db.query_one("SELECT embedding FROM chunks LIMIT 1")

    def query(self, vector: List[float], top_n: int, filters: dict) -> List[Tuple[int, float]]:
        where, params = chunk_filter_sql(filters)
        rows = self.db.query("SELECT c.id, c.embedding FROM chunks c WHERE c.embedding IS NOT NULL AND " + where, params)
        scored = []
        nq = math.sqrt(sum(x * x for x in vector)) or 1.0
        for r in rows:
            v = from_bytes(r["embedding"])
            if len(v) != len(vector):
                continue
            dot = sum(a * b for a, b in zip(vector, v))
            nv = math.sqrt(sum(b * b for b in v)) or 1.0
            scored.append((r["id"], dot / (nq * nv)))
        scored.sort(key=lambda t: (-t[1], t[0]))
        return scored[:top_n]


class ChromaVectorBackend:
    """Optional adapter for ChromaDB. Embeddings are computed by Local RAG Hub and passed in explicitly."""

    name = "chroma"

    def __init__(self, path, collection: str = "lrh_chunks", client=None, db=None):
        if client is None:
            if importlib.util.find_spec("chromadb") is None:
                raise CapabilityError("Chroma backend needs the optional package 'chromadb'", ["chromadb"])
            import chromadb
            client = chromadb.PersistentClient(path=str(path))
        self._col = client.get_or_create_collection(collection, metadata={"hnsw:space": "cosine"})
        self.db = db

    def upsert_many(self, items) -> None:
        if not items:
            return
        self._col.upsert(ids=[m.get("vector_id") or str(i) for i, _, m in items], embeddings=[v for _, v, _ in items],
                         metadatas=[{k: ("" if m.get(k) is None else m[k]) for k in
                                     ("collection", "source_id", "trust_level", "verification_status")}
                                    for _, _, m in items])

    def delete(self, chunk_ids) -> None:
        ids = [str(i) for i in chunk_ids]
        if ids:
            self._col.delete(ids=ids)

    def ready(self):
        self._col.count()

    def query(self, vector, top_n, filters):
        if self.db is not None:
            # SQL is the visibility boundary for both search modes. Each new external vector
            # has a unique ID even if its surrounding SQLite transaction rolls back.
            where, params = chunk_filter_sql(filters)
            rows = self.db.query("SELECT id,vector_id FROM chunks c WHERE " + where, params)
            active = {r["vector_id"] or str(r["id"]): r["id"] for r in rows}
            keys, hits = list(active), []
            for start in range(0, len(keys), 1000):
                res = self._col.query(query_embeddings=[vector], ids=keys[start:start + 1000], n_results=top_n)
                hits.extend((active[vid], 1.0 - float(distance))
                            for vid, distance in zip(res["ids"][0], res["distances"][0]))
            return sorted(hits, key=lambda hit: (-hit[1], hit[0]))[:top_n]
        conds = [{"trust_level": {"$ne": "blocked"}}]
        if filters.get("collection"):
            conds.append({"collection": filters["collection"]})
        if filters.get("source_ids"):
            conds.append({"source_id": {"$in": list(filters["source_ids"])}})
        if filters.get("trust_levels"):
            conds.append({"trust_level": {"$in": list(filters["trust_levels"])}})
        if filters.get("verification"):
            conds.append({"verification_status": {"$in": list(filters["verification"])}})
        if filters.get("exclude_failed"):
            conds.append({"verification_status": {"$ne": "failed"}})
        res = self._col.query(query_embeddings=[vector], n_results=top_n, where={"$and": conds} if len(conds) > 1 else conds[0])
        ids = res.get("ids", [[]])[0]
        dists = res.get("distances", [[]])[0]
        return [(int(i), 1.0 - float(d)) for i, d in zip(ids, dists)]


def get_vector_backend(name: str, db: Database, chroma_path=None):
    if name == "sqlite":
        return SqliteVectorBackend(db)
    if name == "chroma":
        return ChromaVectorBackend(chroma_path, db=db)
    raise ValueError("unknown vector backend %r" % name)
