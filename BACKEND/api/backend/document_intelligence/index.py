"""Phase-2 Slice C: local chunk index (BM25 + optional dense) for retrieval experiments.

Does not touch KB Qdrant collections or onboarding. Default store is on-disk under
reports/indexes/. Dense vectors use fastembed when available; BM25 always works.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from document_intelligence.chunking import chunk_document, load_parsed_document, write_chunks_json
from document_intelligence.models import ChunkPack, DocumentChunk
from document_intelligence.retrieval_eval import (
    BM25_B,
    BM25_EPSILON,
    BM25_K1,
    Bm25ChunkIndex,
    evaluate_with_search,
    load_gold,
)
from document_intelligence.typo_tolerance import corrected_terms, document_vocabulary

SearchMode = Literal["bm25", "dense", "hybrid"]

DEFAULT_DENSE_MODEL = "BAAI/bge-small-en-v1.5"
RRF_K = 60


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _point_id(chunk_id: str) -> int:
    """Stable unsigned-ish int id for optional Qdrant later (unused until Slice D+/KB)."""
    return int(hashlib.sha1(chunk_id.encode("utf-8")).hexdigest()[:15], 16)


def _rrf_fuse(
    ranked_lists: list[list[str]],
    *,
    k: int = RRF_K,
) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, chunk_id in enumerate(ranked, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


class DenseEmbedder:
    """Thin fastembed wrapper. Lazy-loads the model on first encode."""

    def __init__(self, model_name: str = DEFAULT_DENSE_MODEL):
        self.model_name = model_name
        self._model = None

    def _ensure(self) -> None:
        if self._model is not None:
            return
        from fastembed import TextEmbedding

        self._model = TextEmbedding(model_name=self.model_name)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self._ensure()
        return [list(v) for v in self._model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        self._ensure()
        # fastembed query path
        if hasattr(self._model, "query_embed"):
            return list(next(self._model.query_embed(text)))
        return list(next(self._model.embed([text])))


def _cosine(a: list[float], b: list[float]) -> float:
    import math

    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1e-12
    nb = math.sqrt(sum(y * y for y in b)) or 1e-12
    return dot / (na * nb)


class ChunkIndex:
    """In-process index over one ChunkPack. Persist via save()/load()."""

    def __init__(
        self,
        pack: ChunkPack,
        *,
        vectors: Optional[list[list[float]]] = None,
        dense_model: Optional[str] = None,
        bm25_k1: float = BM25_K1,
        bm25_b: float = BM25_B,
        bm25_epsilon: float = BM25_EPSILON,
    ):
        if vectors is not None and len(vectors) != len(pack.chunks):
            raise ValueError("vectors length must match chunk count")
        self.pack = pack
        self.vectors = vectors
        self.dense_model = dense_model
        self.bm25_k1 = bm25_k1
        self.bm25_b = bm25_b
        self.bm25_epsilon = bm25_epsilon
        self._bm25 = Bm25ChunkIndex(
            pack.chunks, k1=bm25_k1, b=bm25_b, epsilon=bm25_epsilon
        )
        self._by_id = {c.chunk_id: c for c in pack.chunks}
        # Every word the document uses. This is the dictionary a mistyped
        # query term is looked up in, so a correction can only ever be a
        # word the document itself contains.
        self._vocabulary = document_vocabulary(pack.chunks)

    @classmethod
    def build(
        cls,
        pack: ChunkPack,
        *,
        with_dense: bool = False,
        dense_model: str = DEFAULT_DENSE_MODEL,
        bm25_k1: float = BM25_K1,
        bm25_b: float = BM25_B,
        bm25_epsilon: float = BM25_EPSILON,
    ) -> "ChunkIndex":
        vectors = None
        model_name = None
        if with_dense:
            emb = DenseEmbedder(dense_model)
            vectors = emb.embed_documents([c.text for c in pack.chunks])
            model_name = dense_model
        return cls(
            pack,
            vectors=vectors,
            dense_model=model_name,
            bm25_k1=bm25_k1,
            bm25_b=bm25_b,
            bm25_epsilon=bm25_epsilon,
        )

    def config(self) -> dict[str, Any]:
        return {
            "document_id": self.pack.document_id,
            "filename": self.pack.filename,
            "chunk_policy": self.pack.policy,
            "max_chars_budget": self.pack.max_chars_budget,
            "chunk_count": self.pack.chunk_count,
            "bm25": {
                "k1": self.bm25_k1,
                "b": self.bm25_b,
                "epsilon": self.bm25_epsilon,
            },
            "dense": {
                "enabled": self.vectors is not None,
                "model": self.dense_model,
                "dims": len(self.vectors[0]) if self.vectors else None,
            },
            "rrf_k": RRF_K,
        }

    def save(self, index_dir: Path) -> Path:
        index_dir.mkdir(parents=True, exist_ok=True)
        write_chunks_json(self.pack, index_dir / "chunks.json")
        meta = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "config": self.config(),
        }
        (index_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if self.vectors is not None:
            try:
                import numpy as np

                np.save(index_dir / "vectors.npy", np.asarray(self.vectors, dtype="float32"))
            except ImportError:
                (index_dir / "vectors.json").write_text(
                    json.dumps(self.vectors), encoding="utf-8"
                )
        return index_dir

    @classmethod
    def load(cls, index_dir: Path) -> "ChunkIndex":
        pack = ChunkPack.model_validate(
            json.loads((index_dir / "chunks.json").read_text(encoding="utf-8"))
        )
        meta = {}
        meta_path = index_dir / "meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        cfg = meta.get("config") or {}
        bm25 = cfg.get("bm25") or {}
        dense = cfg.get("dense") or {}
        vectors = None
        npy = index_dir / "vectors.npy"
        js = index_dir / "vectors.json"
        if npy.exists():
            import numpy as np

            vectors = np.load(npy).tolist()
        elif js.exists():
            vectors = json.loads(js.read_text(encoding="utf-8"))
        return cls(
            pack,
            vectors=vectors,
            dense_model=dense.get("model"),
            bm25_k1=float(bm25.get("k1", BM25_K1)),
            bm25_b=float(bm25.get("b", BM25_B)),
            bm25_epsilon=float(bm25.get("epsilon", BM25_EPSILON)),
        )

    def _dense_rank(self, query: str, top_k: int) -> list[tuple[DocumentChunk, float]]:
        if not self.vectors or not self.dense_model:
            raise ValueError("dense search requested but index has no vectors")
        emb = DenseEmbedder(self.dense_model)
        qv = emb.embed_query(query)
        scored = [
            (self.pack.chunks[i], _cosine(qv, self.vectors[i]))
            for i in range(len(self.pack.chunks))
        ]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

    def effective_mode(self, mode: SearchMode) -> str:
        """Requested mode after accounting for missing dense vectors."""
        if mode == "hybrid" and self.vectors is None:
            return "bm25_fallback"
        return mode

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        mode: SearchMode = "hybrid",
    ) -> list[dict[str, Any]]:
        if top_k <= 0:
            raise ValueError("top_k must be > 0")
        if not (query or "").strip():
            raise ValueError("query must be non-empty")

        effective = self.effective_mode(mode)
        bm25_hits: list[tuple[DocumentChunk, float]] = []
        dense_hits: list[tuple[DocumentChunk, float]] = []

        # A mistyped query term scores zero against every chunk, so the
        # answer path abstains on a document that plainly contains the
        # thing the reader asked for. The correction widens the query with
        # the document's own word for the typo -- it never replaces the
        # original term, so a wrong correction costs ranking noise rather
        # than the passage the query already found.
        search_query = query
        corrections = corrected_terms(query, self._vocabulary)
        if corrections:
            search_query = f"{query} {' '.join(corrections)}"

        if mode in ("bm25", "hybrid"):
            bm25_hits = self._bm25.search(search_query, top_k=max(top_k, 20))
        if mode == "dense":
            if self.vectors is None:
                raise ValueError("no dense vectors in index; rebuild with --with-dense")
            dense_hits = self._dense_rank(search_query, top_k=max(top_k, 20))
        elif mode == "hybrid" and self.vectors is not None:
            dense_hits = self._dense_rank(search_query, top_k=max(top_k, 20))

        if effective in ("bm25", "bm25_fallback"):
            fused = [(c.chunk_id, s) for c, s in bm25_hits]
        elif effective == "dense":
            fused = [(c.chunk_id, s) for c, s in dense_hits]
        else:
            lists = []
            if bm25_hits:
                lists.append([c.chunk_id for c, _ in bm25_hits])
            if dense_hits:
                lists.append([c.chunk_id for c, _ in dense_hits])
            fused = _rrf_fuse(lists) if lists else []

        out: list[dict[str, Any]] = []
        for rank, (cid, score) in enumerate(fused[:top_k], start=1):
            chunk = self._by_id[cid]
            cell_pins = [
                tc.format(filename=chunk.filename)
                for tc in (chunk.table_cell_citations or [])
            ]
            out.append(
                {
                    "rank": rank,
                    "score": score,
                    # Whether `score` may be read as a probability. BM25 and
                    # RRF are relevance metrics, not probabilities -- a BM25
                    # score of 0.0 is a weak match, not "0% likely". The
                    # client used to guess from the value's range and
                    # rendered BM25 scores as percentages, which is a
                    # confidence nobody computed. Only a calibrated
                    # probability may be shown as a percentage.
                    "score_is_probability": False,
                    "chunk_id": chunk.chunk_id,
                    "citation": chunk.citation,
                    "page_start": chunk.page_start,
                    "page_end": chunk.page_end,
                    "heading_text": chunk.heading_text,
                    "table_id": chunk.table_id,
                    "table_cell_citations": cell_pins,
                    "text_preview": (chunk.text or "")[:240],
                    "requested_mode": mode,
                    "effective_mode": effective,
                    "chunk": chunk,
                }
            )
        return out

    def all_chunks_as_dicts(self) -> list[dict[str, Any]]:
        """Every chunk as a plain dict.

        Used by the structural (outline) answer path, which reads the
        document's headings rather than searching for passages.
        """
        out: list[dict[str, Any]] = []
        for chunk in self.pack.chunks:
            row = chunk.model_dump() if hasattr(chunk, "model_dump") else dict(chunk)
            out.append(row)
        return out

    def chunk_by_id(self, chunk_id: str) -> Optional[DocumentChunk]:
        """Chunk behind a hit id, namespaced (`job::chunk`) ids included."""
        key = str(chunk_id or "")
        if not key:
            return None
        direct = self._by_id.get(key)
        if direct is not None:
            return direct
        if "::" in key:
            # Multi-doc hits carry a namespaced id; the local index is keyed bare.
            return self._by_id.get(key.split("::", 1)[1])
        return None

    def hit_for_chunk_id(self, chunk_id: str) -> Optional[dict[str, Any]]:
        """Lookup a single chunk as a search-style hit dict (for elaborate anchoring)."""
        chunk = self.chunk_by_id(chunk_id)
        if chunk is None:
            return None
        cell_pins = [
            tc.format(filename=chunk.filename)
            for tc in (chunk.table_cell_citations or [])
        ]
        return {
            "rank": None,
            "score": None,
            "chunk_id": chunk.chunk_id,
            "citation": chunk.citation,
            "page_start": chunk.page_start,
            "page_end": chunk.page_end,
            "heading_text": chunk.heading_text,
            "table_id": chunk.table_id,
            "table_cell_citations": cell_pins,
            "text_preview": (chunk.text or "")[:240],
            "requested_mode": None,
            "effective_mode": None,
            "chunk": chunk,
        }

    def search_tuples(
        self,
        query: str,
        top_k: int,
        *,
        mode: SearchMode = "hybrid",
    ) -> list[tuple[DocumentChunk, float]]:
        """Adapter for evaluate_with_search."""
        return [(h["chunk"], float(h["score"])) for h in self.search(query, top_k=top_k, mode=mode)]


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Build/search local doc_intel chunk index (Slice C)")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="Build index from parsed report or chunks JSON")
    b.add_argument("--parsed", type=Path)
    b.add_argument("--chunks", type=Path)
    b.add_argument("--doc-id", type=str, default=None)
    b.add_argument("--max-chars", type=int, default=4000)
    b.add_argument("--out", type=Path, required=True, help="Index directory")
    b.add_argument("--with-dense", action="store_true")
    b.add_argument("--dense-model", type=str, default=DEFAULT_DENSE_MODEL)

    s = sub.add_parser("search", help="Search an index directory")
    s.add_argument("--index", type=Path, required=True)
    s.add_argument("--query", type=str, required=True)
    s.add_argument("--top-k", type=int, default=5)
    s.add_argument("--mode", choices=["bm25", "dense", "hybrid"], default="hybrid")

    e = sub.add_parser("eval", help="Run labeled retrieval gold against an index")
    e.add_argument("--index", type=Path, required=True)
    e.add_argument("--gold", type=Path, required=True)
    e.add_argument("--out", type=Path, required=True)
    e.add_argument("--top-k", type=int, default=5)
    e.add_argument("--mode", choices=["bm25", "dense", "hybrid"], default="bm25")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.cmd == "build":
        if args.chunks:
            pack = ChunkPack.model_validate(
                json.loads(args.chunks.read_text(encoding="utf-8"))
            )
        elif args.parsed:
            doc = load_parsed_document(args.parsed, doc_id=args.doc_id)
            pack = chunk_document(doc, max_chars=args.max_chars)
        else:
            print("Provide --parsed or --chunks", flush=True)
            return 2
        index = ChunkIndex.build(
            pack, with_dense=args.with_dense, dense_model=args.dense_model
        )
        path = index.save(args.out)
        print(path)
        print(json.dumps(index.config(), indent=2))
        return 0

    if args.cmd == "search":
        index = ChunkIndex.load(args.index)
        hits = index.search(args.query, top_k=args.top_k, mode=args.mode)
        for h in hits:
            h = dict(h)
            h.pop("chunk", None)
            print(json.dumps(h, ensure_ascii=False))
        return 0

    if args.cmd == "eval":
        index = ChunkIndex.load(args.index)
        gold = load_gold(args.gold)
        effective = index.effective_mode(args.mode)

        def search_fn(query: str, k: int):
            return index.search_tuples(query, k, mode=args.mode)

        report = evaluate_with_search(
            index.pack,
            gold,
            search_fn,
            top_k=args.top_k,
            config={
                **index.config(),
                "top_k": args.top_k,
                "requested_mode": args.mode,
                "effective_mode": effective,
            },
            caveats=[
                "phrase_anywhere_in_chunk alone is not a pass.",
                "must_find_phrase must appear in block_citations/table_cell_citations text on expected_page.",
                "empty_query and document_id_mismatch fail without calling search.",
            ],
            extra_report={
                "index_config": index.config(),
                "requested_mode": args.mode,
                "effective_mode": effective,
            },
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(args.out)
        print(report["summary"])
        if effective == "bm25_fallback":
            print("note: hybrid requested but no dense vectors → effective_mode=bm25_fallback", flush=True)
        return 0 if report["summary"]["failed"] == 0 else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
