"""Embedding backends. The default 'hash' backend is deterministic and needs no model download."""
import array
import hashlib
import importlib.util
import math
import os
import re
from typing import Callable, List, Optional

from .errors import CapabilityError

_TOKEN = re.compile(r"\w+", re.UNICODE)


def _have(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


class HashEmbedding:
    """Signed feature hashing of words, word bigrams and character trigrams (works for Korean too)."""

    name = "hash"

    def __init__(self, dim: int = 256):
        self.dim = dim

    def _add(self, vec: List[float], feature: str, weight: float) -> None:
        h = int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "big")
        vec[h % self.dim] += weight if (h >> 63) & 1 else -weight

    def embed(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        tokens = [t.lower() for t in _TOKEN.findall(text or "")]
        for i, tok in enumerate(tokens):
            self._add(vec, "w:" + tok, 1.0)
            if i + 1 < len(tokens):
                self._add(vec, "b:" + tok + " " + tokens[i + 1], 0.6)
            padded = "^" + tok + "$"
            for j in range(len(padded) - 2):
                self._add(vec, "c:" + padded[j:j + 3], 0.35)
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm else vec


class SentenceTransformerEmbedding:
    """Optional backend. The model is loaded lazily (may download weights on first use)."""

    name = "sentence-transformers"

    def __init__(self, model: Optional[str] = None):
        self.model_name = model or os.environ.get("LRH_ST_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
        self._model = None
        self.dim = 0

    def embed(self, text: str) -> List[float]:
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model_name)
            self.dim = self._model.get_sentence_embedding_dimension()
        v = self._model.encode(text or "", normalize_embeddings=True)
        return [float(x) for x in v]


def get_embedding(name: str, _have: Callable[[str], bool] = _have):
    if name == "hash":
        return HashEmbedding()
    if name == "sentence-transformers":
        if not _have("sentence_transformers"):
            raise CapabilityError("sentence-transformers backend needs the optional package 'sentence-transformers'",
                                  ["sentence-transformers"])
        return SentenceTransformerEmbedding()
    raise ValueError("unknown embedding backend %r" % name)


def cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def to_bytes(vec: List[float]) -> bytes:
    return array.array("f", vec).tobytes()


def from_bytes(blob: bytes) -> List[float]:
    a = array.array("f")
    a.frombytes(blob)
    return list(a)
