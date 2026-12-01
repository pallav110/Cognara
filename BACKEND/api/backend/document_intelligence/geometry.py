"""Block-level geometry for exact passage highlighting (Level 1).

The ingest pipeline already stores real PDF geometry: `parsed.json` carries one
`DocumentBlock` per parsed block with a 1-based `page_start`, reading-order
`line_start`/`line_end` and a genuine `bbox` (Docling `coord_origin=BOTTOMLEFT`,
PDF points). Chunks in `chunks.json` reference those blocks by `block_id`.

Retrieval, however, only ever surfaced page/line numbers. This module closes that
gap: given a job and the block ids a chunk was built from, it returns the stored
boxes so the client can paint a highlight on the rendered page without guessing.

Nothing here invents geometry. A block with no stored bbox is reported with
`bbox: None` and the caller must fall back to a lower-precision strategy — never
to a fabricated rectangle.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# A parsed document can be tens of megabytes; keep only the most recently used
# few so a busy API process does not hold every document it has ever served.
_MAX_CACHED_DOCS = 6
_MAX_BLOCK_TEXT_CHARS = 280
_MAX_BLOCKS_PER_HIT = 12

_cache: dict[str, tuple[float, dict[str, dict[str, Any]], bool]] = {}
_cache_order: list[str] = []
_lock = threading.Lock()


def _cache_key(company_code: str, job_id: str, attempt: int) -> str:
    return f"{company_code}/{job_id}/a{int(attempt)}"


def _put(key: str, mtime: float, blocks: dict[str, dict[str, Any]], *, sidecar: bool) -> None:
    with _lock:
        _cache[key] = (mtime, blocks, sidecar)
        if key in _cache_order:
            _cache_order.remove(key)
        _cache_order.append(key)
        while len(_cache_order) > _MAX_CACHED_DOCS:
            evicted = _cache_order.pop(0)
            _cache.pop(evicted, None)


def clear_geometry_cache() -> None:
    """Drop cached parsed documents (tests / after a re-ingest)."""
    with _lock:
        _cache.clear()
        _cache_order.clear()


def _bbox_payload(bbox: Any) -> Optional[dict[str, Any]]:
    """BBox -> plain dict, or None when the block carries no real geometry."""
    if bbox is None:
        return None
    if isinstance(bbox, dict):
        raw = bbox
    else:
        raw = {
            "l": getattr(bbox, "l", None),
            "t": getattr(bbox, "t", None),
            "r": getattr(bbox, "r", None),
            "b": getattr(bbox, "b", None),
            "coord_origin": getattr(bbox, "coord_origin", "") or "",
        }
    values = {k: raw.get(k) for k in ("l", "t", "r", "b")}
    if any(v is None for v in values.values()):
        return None
    try:
        return {
            "l": float(values["l"]),
            "t": float(values["t"]),
            "r": float(values["r"]),
            "b": float(values["b"]),
            "coord_origin": str(raw.get("coord_origin") or "") or "BOTTOMLEFT",
        }
    except (TypeError, ValueError):
        return None


def build_geometry_sidecar(parsed: Any, path: Path) -> Optional[Path]:
    """Write the compact `index/geometry.json` map for a parsed document.

    Only the fields highlighting needs are kept (page, reading-order lines,
    content type, bbox, a short text slice), which turns a ~6 MB `parsed.json`
    into a few hundred KB that loads in milliseconds on the answer path.
    Written atomically so a reader never sees a partial file.
    """
    blocks: dict[str, dict[str, Any]] = {}
    for block in getattr(parsed, "blocks", None) or []:
        block_id = str(getattr(block, "block_id", "") or "")
        if not block_id:
            continue
        blocks[block_id] = {
            "block_id": block_id,
            "page": getattr(block, "page_start", None),
            "line_start": getattr(block, "line_start", None),
            "line_end": getattr(block, "line_end", None),
            "content_type": getattr(block, "content_type", None) or "other",
            "bbox": _bbox_payload(getattr(block, "bbox", None)),
            "text": str(getattr(block, "text", "") or "")[:_MAX_BLOCK_TEXT_CHARS],
        }

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "document_id": str(getattr(parsed, "document_id", "") or ""),
        "pages_count": int(getattr(parsed, "pages_count", 0) or 0),
        # Provenance, carried with the geometry so the answer path can say how
        # the highlighted text was produced without another database read.
        "pipeline_settings": dict(getattr(parsed, "pipeline_settings", None) or {}),
        "blocks": blocks,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def _load_block_map(company_code: str, job_id: str, attempt: int) -> dict[str, dict[str, Any]]:
    """`block_id -> {page, line_start, line_end, content_type, bbox, text}`.

    Prefers the compact `index/geometry.json` sidecar; falls back to reading
    `parsed.json` for documents indexed before the sidecar existed.
    """
    from document_intelligence.ingest import resolve_contained

    key = _cache_key(company_code, job_id, attempt)
    try:
        root = f"a{int(attempt)}"
        sidecar: Path = resolve_contained(company_code, job_id, root, "index", "geometry.json")
        path: Path = resolve_contained(company_code, job_id, root, "parsed.json")
    except Exception as exc:  # noqa: BLE001 - containment errors must not break an answer
        logger.warning("geometry: cannot resolve artifacts for %s: %s", key, exc)
        return {}

    use_sidecar = sidecar.exists()
    source = sidecar if use_sidecar else path
    if not source.exists():
        return {}

    try:
        mtime = source.stat().st_mtime
    except OSError:
        return {}

    with _lock:
        cached = _cache.get(key)
    if cached is not None and cached[0] == mtime and cached[2] == use_sidecar:
        return cached[1]

    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("geometry: failed to read %s for %s: %s", source.name, key, exc)
        return {}

    blocks: dict[str, dict[str, Any]] = {}
    if use_sidecar:
        for block_id, entry in (raw.get("blocks") or {}).items():
            if isinstance(entry, dict):
                blocks[str(block_id)] = entry
    else:
        for block in raw.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            block_id = str(block.get("block_id") or "")
            if not block_id:
                continue
            blocks[block_id] = {
                "block_id": block_id,
                "page": block.get("page_start"),
                "line_start": block.get("line_start"),
                "line_end": block.get("line_end"),
                "content_type": block.get("content_type") or "other",
                "bbox": _bbox_payload(block.get("bbox")),
                "text": str(block.get("text") or "")[:_MAX_BLOCK_TEXT_CHARS],
            }

    _put(key, mtime, blocks, sidecar=use_sidecar)
    return blocks


def _union_bbox(boxes: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Smallest box containing every given box, when they share a coord origin."""
    if not boxes:
        return None
    origins = {str(b.get("coord_origin") or "") for b in boxes}
    if len(origins) != 1:
        return None
    return {
        "l": min(b["l"] for b in boxes),
        "t": max(b["t"] for b in boxes),
        "r": max(b["r"] for b in boxes),
        "b": min(b["b"] for b in boxes),
        "coord_origin": boxes[0].get("coord_origin") or "BOTTOMLEFT",
    }


def resolve_passages(
    company_code: str,
    job_id: str,
    attempt: int,
    *,
    block_ids: Optional[list[str]] = None,
    block_citations: Optional[list[Any]] = None,
    max_blocks: int = _MAX_BLOCKS_PER_HIT,
) -> list[dict[str, Any]]:
    """Stored geometry for the blocks behind one retrieved chunk, grouped by page.

    Returns pages in ascending order, each with its blocks. Blocks that have no
    stored bbox are still returned (so callers can fall back to text matching)
    but `bbox` is `None` — geometry is never approximated.
    """
    ids: list[str] = [str(b) for b in (block_ids or []) if b]
    if not ids:
        for pin in block_citations or []:
            pin_id = pin.get("block_id") if isinstance(pin, dict) else getattr(pin, "block_id", None)
            if pin_id:
                ids.append(str(pin_id))
    if not ids:
        return []

    blocks = _load_block_map(company_code, job_id, int(attempt))
    if not blocks:
        return []

    # Preserve retrieval order and drop duplicates; cap the work per hit.
    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for block_id in ids:
        if block_id in seen:
            continue
        seen.add(block_id)
        entry = blocks.get(block_id)
        if entry is None:
            continue
        ordered.append(entry)
        if len(ordered) >= max_blocks:
            break

    if not ordered:
        return []

    by_page: dict[int, list[dict[str, Any]]] = {}
    unplaced: list[dict[str, Any]] = []
    for entry in ordered:
        page = entry.get("page")
        if isinstance(page, int) and page > 0:
            by_page.setdefault(page, []).append(entry)
        else:
            unplaced.append(entry)

    passages: list[dict[str, Any]] = []
    for page in sorted(by_page):
        page_blocks = by_page[page]
        boxes = [b["bbox"] for b in page_blocks if b.get("bbox")]
        passages.append(
            {
                "page_index": page - 1,  # 0-based internal index (PDF array position)
                "page_number": page,  # 1-based internal page index
                "page_label": f"p.{page}",  # printed label; matches stored page_start
                "bbox": _union_bbox(boxes),
                "text": "\n".join(b["text"] for b in page_blocks if b.get("text"))[:1600],
                "blocks": page_blocks,
            }
        )
    if unplaced:
        boxes = [b["bbox"] for b in unplaced if b.get("bbox")]
        passages.append(
            {
                "page_index": None,
                "page_number": None,
                "page_label": "",
                "bbox": _union_bbox(boxes),
                "text": "\n".join(b["text"] for b in unplaced if b.get("text"))[:1600],
                "blocks": unplaced,
            }
        )
    return passages


def _chunk_block_ids(chunk: Any) -> list[str]:
    ids = [str(b) for b in (getattr(chunk, "block_ids", None) or []) if b]
    if ids:
        return ids
    return [
        str(getattr(pin, "block_id", "") or "")
        for pin in (getattr(chunk, "block_citations", None) or [])
        if getattr(pin, "block_id", None)
    ]


def attach_geometry(
    public_hits: list[dict[str, Any]],
    chunk_lookup: Any,
    jobs_by_id: dict[str, Any],
) -> list[dict[str, Any]]:
    """Add `block_ids` + `passages` (stored bboxes) to already-public hit dicts.

    `chunk_lookup(chunk_id) -> DocumentChunk | None` resolves the chunk behind a
    hit, including namespaced (`job::chunk`) ids. A hit whose document cannot be
    resolved is returned unchanged rather than with invented geometry.
    """
    if not public_hits or not jobs_by_id:
        return public_hits

    for hit in public_hits:
        if not isinstance(hit, dict):
            continue
        try:
            chunk = chunk_lookup(hit.get("chunk_id"))
        except Exception as exc:  # noqa: BLE001 - geometry is best-effort
            # A lookup that raises must not take the whole answer down: without
            # geometry the viewer falls back to text matching, which is still
            # a correct (if less precise) highlight.
            logger.warning(
                "geometry: chunk lookup failed for %s: %s", hit.get("chunk_id"), exc
            )
            continue
        if chunk is None:
            continue
        document_id = str(getattr(chunk, "document_id", "") or "")
        job = jobs_by_id.get(document_id)
        if job is None:
            continue
        block_ids = _chunk_block_ids(chunk)
        if not block_ids:
            continue
        hit["block_ids"] = block_ids
        try:
            hit["passages"] = resolve_passages(
                str(getattr(job, "company_code", "") or ""),
                str(getattr(job, "id", "") or ""),
                int(getattr(job, "attempt", 0) or 0),
                block_ids=block_ids,
                block_citations=getattr(chunk, "block_citations", None),
            )
        except Exception as exc:  # noqa: BLE001 - geometry is best-effort
            logger.warning(
                "geometry: failed for chunk %s of job %s: %s",
                hit.get("chunk_id"),
                getattr(job, "id", "?"),
                exc,
            )
            hit["passages"] = []
    return public_hits
