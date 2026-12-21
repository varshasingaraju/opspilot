"""The knowledge base: runbooks and past postmortems, searchable in three ways.

1. Keyword search (BM25): scores chunks by shared words, weighting rare words
   more. Great for exact names like BANK_TIMEOUT_MS or OOMKilled.
2. Meaning search (embeddings + Chroma): each chunk becomes a list of 384 numbers
   that captures its meaning; the closest chunks to the question win, even when
   they use different words ("payments slow" ~ "high latency calling the bank").
3. Hybrid: both result lists merged with Reciprocal Rank Fusion, then a re-ranker
   model reads the question together with each candidate and re-orders them.

Everything runs locally on the CPU. The two small models (about 90 MB together)
download once into .cache/models.
"""

import hashlib
import os
import re
from dataclasses import dataclass

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")  # harmless Windows warning from the model downloader

import chromadb
from fastembed import TextEmbedding
from fastembed.rerank.cross_encoder import TextCrossEncoder
from rank_bm25 import BM25Okapi

from opspilot.config import CACHE_DIR, KNOWLEDGE_DIR, POSTMORTEM_DIR, USE_POSTMORTEMS

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
CANDIDATES = 20  # how many results each search method hands to the next stage
RRF_K = 60  # standard constant in Reciprocal Rank Fusion; dampens the gap between rank 1 and rank 2
METHODS = ("keyword", "meaning", "hybrid", "hybrid+rerank")

STOPWORDS = set(
    "a an and are as at be by do does for from how i if in is it its my not of on or so that the this to was what when "
    "which why with".split()
)


@dataclass
class Chunk:
    id: str
    source: str  # e.g. "runbooks/service-down.md"
    title: str
    section: str
    text: str


def load_chunks() -> list[Chunk]:
    """Split every Markdown file into one chunk per '## ' section.

    Each chunk starts with its document title and section name, so a chunk that
    says "Restart the service" still carries which runbook it came from.
    """
    chunks = []
    for path in sorted(KNOWLEDGE_DIR.glob("*/*.md")):
        if not USE_POSTMORTEMS and path.parent == POSTMORTEM_DIR:
            continue  # evaluation mode: past incidents must not leak answers
        source = path.relative_to(KNOWLEDGE_DIR).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        title = next((line[2:].strip() for line in lines if line.startswith("# ")), path.stem)
        sections: list[tuple[str, list[str]]] = [("Introduction", [])]
        for line in lines:
            if line.startswith("## "):
                sections.append((line[3:].strip(), []))
            elif not line.startswith("# "):
                sections[-1][1].append(line)
        for section, body in sections:
            body_text = "\n".join(body).strip()
            if body_text:
                text = f"{title}\n## {section}\n{body_text}"
                chunk_id = hashlib.sha1(f"{source}\n{text}".encode()).hexdigest()[:16]
                chunks.append(Chunk(chunk_id, source, title, section, text))
    return chunks


def tokenize(text: str) -> list[str]:
    """Words for keyword search. Also splits names into parts, so a search for 'timeout'
    finds BANK_TIMEOUT_MS and TimeoutError: 'BANK_TIMEOUT_MS' -> bank_timeout_ms, bank, timeout, ms."""
    tokens = []
    for word in re.findall(r"[A-Za-z0-9_]+", text):
        tokens.append(word.lower())
        parts = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", word)
        if len(parts) > 1:
            tokens.extend(p.lower() for p in parts)
    return [t for t in tokens if t not in STOPWORDS]


class KnowledgeBase:
    def __init__(self):
        models = str(CACHE_DIR / "models")
        self.embedder = TextEmbedding(EMBEDDING_MODEL, cache_dir=models)
        self.reranker = TextCrossEncoder(RERANK_MODEL, cache_dir=models)
        db = chromadb.PersistentClient(
            path=str(CACHE_DIR / "chroma"), settings=chromadb.Settings(anonymized_telemetry=False)
        )
        # embedding_function=None: we compute embeddings ourselves with fastembed.
        self.collection = db.get_or_create_collection(
            "knowledge", embedding_function=None, metadata={"hnsw:space": "cosine"}
        )
        self.chunks: dict[str, Chunk] = {}
        self.refresh()

    def refresh(self) -> None:
        """Bring the index up to date with the files on disk. Only new or edited sections are
        embedded again, so adding one postmortem is quick even when there are hundreds."""
        current = {c.id: c for c in load_chunks()}
        if current.keys() == self.chunks.keys():
            return
        indexed = set(self.collection.get(include=[])["ids"])
        stale = list(indexed - current.keys())
        if stale:
            self.collection.delete(ids=stale)
        new = [c for c in current.values() if c.id not in indexed]
        if new:
            vectors = self.embedder.passage_embed([c.text for c in new])
            self.collection.add(
                ids=[c.id for c in new],
                embeddings=[v.tolist() for v in vectors],
                documents=[c.text for c in new],
                metadatas=[{"source": c.source, "section": c.section} for c in new],
            )
        self.chunks = current
        self._ids = list(current)
        self._bm25 = BM25Okapi([tokenize(current[i].text) for i in self._ids])

    def keyword_search(self, query: str, k: int) -> list[str]:
        scores = self._bm25.get_scores(tokenize(query))
        ranked = sorted(range(len(self._ids)), key=lambda i: scores[i], reverse=True)
        return [self._ids[i] for i in ranked[:k] if scores[i] > 0]

    def meaning_search(self, query: str, k: int) -> list[str]:
        vector = next(iter(self.embedder.query_embed(query))).tolist()
        found = self.collection.query(query_embeddings=[vector], n_results=min(k, len(self._ids)))
        return found["ids"][0]

    def search(self, query: str, k: int = 3, method: str = "hybrid+rerank") -> list[dict]:
        """Find the k most relevant chunks. method is one of METHODS (the eval compares them)."""
        if method not in METHODS:
            raise ValueError(f"method must be one of {METHODS}")
        self.refresh()
        if method == "keyword":
            ids = self.keyword_search(query, k)
        elif method == "meaning":
            ids = self.meaning_search(query, k)
        else:
            # Reciprocal Rank Fusion: a chunk scores 1/(60 + rank) in each list it appears in.
            # Being near the top of either list, or fairly high in both, lifts it.
            fused: dict[str, float] = {}
            for ranking in (self.keyword_search(query, CANDIDATES), self.meaning_search(query, CANDIDATES)):
                for rank, chunk_id in enumerate(ranking, start=1):
                    fused[chunk_id] = fused.get(chunk_id, 0) + 1 / (RRF_K + rank)
            ids = sorted(fused, key=fused.get, reverse=True)
            if method == "hybrid+rerank":
                # The re-ranker reads question and chunk TOGETHER, which is slower but much more
                # accurate than comparing two separately made embeddings. So: only the top candidates.
                ids = ids[:CANDIDATES]
                scores = list(self.reranker.rerank(query, [self.chunks[i].text for i in ids]))
                ids = [i for _, i in sorted(zip(scores, ids), reverse=True)]
            ids = ids[:k]
        return [
            {"source": self.chunks[i].source, "title": self.chunks[i].title, "section": self.chunks[i].section,
             "text": self.chunks[i].text}
            for i in ids
        ]
